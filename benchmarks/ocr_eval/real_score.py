"""Scoring of ADR-225 round r2: paired comparison of every arm with the CORE reference."""

import random
import statistics

from benchmarks.ocr_eval.metrics import best_teds, product_tables, score_page
from benchmarks.ocr_eval.score import REFERENCE_ARM, nearest_rank, text_metrics
from src.application.services.ocr_markup import parse_html_tables, table_text

BOOTSTRAP = 2000
BOOTSTRAP_SEED = 22503
PHOTO_F1_MARGIN = 0.02
HAND_CER_MARGIN = 0.03


def score_arm(arm_file, cases):
    """Score every page once; an error or a missing page counts as an empty reply."""
    by_id = {row["id"]: row for row in arm_file["results"] if row.get("rep", 0) == 0}
    rows = []
    for case in cases:
        reply = by_id.get(case["id"]) or {"error": "missing"}
        raw, fmt = reply.get("raw") or "", reply.get("fmt", "plain")
        truths = [t for html in case["tables_html"] for t in parse_html_tables(html)]
        text = "\n".join([case["text"], *(table_text(t) for t in truths)])
        row = score_page({"text": text, "table": None}, raw, fmt)
        row.update(
            id=case["id"], error=reply.get("error"), finish=reply.get("finish_reason")
        )
        if truths:
            found = product_tables(raw, fmt)
            row["teds"] = statistics.mean(best_teds(found, t)[0] for t in truths)
        rows.append(row)
    waits = [
        r["latency_s"] for r in arm_file["results"] if r.get("latency_s") is not None
    ]
    tables = [r["teds"] for r in rows if "teds" in r]
    return {
        **text_metrics(rows),
        "pages": len(rows),
        "errors": sum(1 for r in rows if r["error"]),
        "empty": sum(1 for r in rows if r["empty"]),
        "invented": sum(1 for r in rows if r["invented"]),
        "truncated": sum(1 for r in rows if r["finish"] == "length"),
        "teds_mean": statistics.mean(tables) if tables else None,
        "table_pages": len(tables),
        "latency_p50_s": nearest_rank(waits, 0.5),
        "latency_p95_s": nearest_rank(waits, 0.95),
        "vram_mib": arm_file.get("resources", {}).get("peak_process_vram_mib"),
        "rows": rows,
    }


def mean_f1(rows):
    """Mean order-free word F1 of the pages."""
    return statistics.mean(r["word_f1"] for r in rows)


def corpus_cer(rows):
    """Character edits over ground-truth characters."""
    return sum(r["edits"] for r in rows) / sum(r["chars"] for r in rows)


def paired_interval(mine, theirs, value, group):
    """95 % bootstrap interval of value(mine) - value(theirs), resampling whole groups."""
    groups = {}
    for a, b in zip(mine, theirs, strict=True):
        groups.setdefault(group(a["id"]), []).append((a, b))
    keys, rng, found = sorted(groups), random.Random(BOOTSTRAP_SEED), []
    for _ in range(BOOTSTRAP):
        pairs = [p for key in rng.choices(keys, k=len(keys)) for p in groups[key]]
        found.append(value([a for a, _ in pairs]) - value([b for _, b in pairs]))
    found.sort()
    return found[int(0.025 * BOOTSTRAP)], found[int(0.975 * BOOTSTRAP) - 1]


def compare(part, mine, reference, group):
    """The registered rule: better only by the margin, beyond chance, without more invention."""
    value, margin = (
        (mean_f1, PHOTO_F1_MARGIN)
        if part == "photo"
        else (corpus_cer, -HAND_CER_MARGIN)
    )
    gain = value(mine["rows"]) - value(reference["rows"])
    low, high = paired_interval(mine["rows"], reference["rows"], value, group)
    clear = (
        gain >= margin and low > 0 if part == "photo" else gain <= margin and high < 0
    )
    honest = mine["invented"] <= reference["invented"]
    whole = not mine["errors"] and not reference["errors"]
    return dict(
        difference=gain,
        interval=[low, high],
        clear=clear,
        honest=honest,
        better=bool(clear and honest) if whole else None,
    )


def evaluate(part, arm_files, cases, group):
    """Score every arm and compare each candidate with the reference."""
    arms = {f["arm"]: score_arm(f, cases) for f in arm_files}
    reference = arms[REFERENCE_ARM]
    return dict(
        part=part,
        arms=arms,
        comparisons={
            name: compare(part, arm, reference, group)
            for name, arm in arms.items()
            if name != REFERENCE_ARM
        },
    )
