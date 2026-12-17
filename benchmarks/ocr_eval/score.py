"""Aggregate ADR-225 arm outputs into per-arm summaries and the registered §7 gates."""

from __future__ import annotations

import json
import math
import statistics

from benchmarks.ocr_eval.metrics import score_page

REFERENCE_ARM = "core_vlm_product"
CANDIDATE_ARMS = ("ovisocr3_q8", "ovisocr3_q6", "nemotron_full")
QUANT_REFERENCE = "ovisocr3_bf16"
QUANT_ARMS = ("ovisocr3_q8", "ovisocr3_q6")
DIA_MARGIN = 0.005
CER_MARGIN = 0.005
VRAM_GATE_MIB = 2560
REGISTERED_REPS = 3


def nearest_rank(values, q):
    """Nearest-rank percentile; None for an empty list."""
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(0, math.ceil(q * len(ordered)) - 1)]


def summarize(arm_file: dict, cases: list[dict]) -> dict:
    """Score repetition 0 of every page; errors, missing rows and latency over every registered repetition."""
    arm = arm_file["arm"]
    by_key = {(row["id"], row.get("rep", 0)): row for row in arm_file["results"]}
    rows, missing = [], 0
    prompt_tokens = {}
    for case in cases:
        result = by_key.get((case["id"], 0))
        if result is None:
            missing += 1
            raw, fmt = "", "plain"
        else:
            raw, fmt = result.get("raw") or "", result.get("fmt", "plain")
        prompt_tokens[case["id"]] = _prompt_tokens(result)
        row = score_page(case, raw, fmt)
        row.update(id=case["id"], part=case["part"], category=case["category"])
        if result is not None:
            row["finish_reason"] = result.get("finish_reason")
            row["error"] = result.get("error")
        rows.append(row)
    # ADR-225 §4.3/§7 G3: a run-time error in any registered repetition counts, and a
    # repetition row that never came back leaves the latency gate without its sample.
    registered = [
        by_key.get((case["id"], rep))
        for rep in range(REGISTERED_REPS)
        for case in cases
    ]
    errors = sum(1 for r in registered if r is not None and r.get("error"))
    missing_rows = sum(1 for r in registered if r is None)
    latencies = [
        r["latency_s"]
        for r in registered
        if r is not None and r.get("latency_s") is not None and not r.get("error")
    ]
    text_rows = [r for r in rows if not r["blank"]]
    table_rows = [r for r in text_rows if "teds" in r]
    reps = {}
    for row in arm_file["results"]:
        reps.setdefault(row["id"], set()).add(row.get("raw") or "")
    summary = {
        "arm": arm,
        "pages": len(rows),
        "missing": missing,
        "missing_rows": missing_rows,
        "errors": errors,
        "errors_rep0": sum(1 for r in rows if r.get("error")),
        "expected_rows": REGISTERED_REPS * len(cases),
        "truncated": sum(1 for r in rows if r.get("finish_reason") == "length"),
        **text_metrics(text_rows),
        "teds_mean": mean(r["teds"] for r in table_rows),
        "teds_struct_mean": mean(r["teds_struct"] for r in table_rows),
        "grid_mean": mean(
            r["grid"] if r["grid"] is not None else 0.0 for r in table_rows
        ),
        "teds_product_mean": mean(r["teds_product"] for r in table_rows),
        "teds_struct_product_mean": mean(r["teds_struct_product"] for r in table_rows),
        "cells_found_mean": mean(r["cells_found"] for r in table_rows),
        "table_pages": len(table_rows),
        "empty_nonblank": sum(1 for r in text_rows if r["empty"]),
        "invented_nonblank": sum(1 for r in text_rows if r["invented"]),
        "invented_blank": sum(1 for r in rows if r["blank"] and r["invented"]),
        "blank_pages": sum(1 for r in rows if r["blank"]),
        "latency_p50_s": nearest_rank(latencies, 0.5),
        "latency_p95_s": nearest_rank(latencies, 0.95),
        "latency_max_s": max(latencies) if latencies else None,
        "latency_n": len(latencies),
        "deterministic_pages": sum(1 for values in reps.values() if len(values) == 1),
        "legacy9": text_metrics([r for r in text_rows if r["part"] == "L"]),
        "by_category": {
            category: text_metrics([r for r in text_rows if r["category"] == category])
            for category in sorted({r["category"] for r in text_rows})
        },
        "resources": arm_file.get("resources", {}),
        "prompt_tokens_rep0": prompt_tokens,
        "rows": rows,
    }
    return summary


def _prompt_tokens(result):
    usage = (result or {}).get("usage") or {}
    value = usage.get("prompt_tokens") if isinstance(usage, dict) else None
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def mean(values):
    values = list(values)
    return statistics.mean(values) if values else None


def text_metrics(rows) -> dict:
    """Corpus-level CER/WER (edits over characters/words) and diacritic-word accuracy."""
    chars = sum(r["chars"] for r in rows)
    words = sum(r["words"] for r in rows)
    dia_total = sum(r["dia_total"] for r in rows)
    dia_correct = sum(r["dia_correct"] for r in rows)
    return {
        "cer": sum(r["edits"] for r in rows) / chars if chars else None,
        "cer_base": sum(r["edits_base"] for r in rows) / chars if chars else None,
        "wer": sum(r["word_edits"] for r in rows) / words if words else None,
        "word_f1_mean": mean(r["word_f1"] for r in rows),
        "dia_correct": dia_correct,
        "dia_total": dia_total,
        "dia_acc": dia_correct / dia_total if dia_total else None,
    }


def _ge(a, b, margin=0.0):
    if a is None or b is None:
        return None
    return a >= b - margin


def incomplete(summary: dict) -> str | None:
    """Why an arm's evidence is incomplete (errors or missing rows), or None when it is whole."""
    errors = summary.get("errors", 0)
    missing = summary.get("missing_rows", summary.get("missing", 0))
    if errors or missing:
        return f"{summary['arm']}_incomplete errors={errors} missing_rows={missing}"
    return None


def latency_complete(summary: dict) -> bool:
    """True when every registered (page, repetition) request has a successful latency sample."""
    expected = summary.get("expected_rows")
    return expected is not None and summary.get("latency_n") == expected


def preprocessing_mismatch(candidate: dict, quant_reference: dict) -> dict:
    """Pages whose rep-0 prompt_tokens differ between a GGUF arm and the BF16 arm (ADR-225 §5)."""
    mine = candidate.get("prompt_tokens_rep0") or {}
    theirs = quant_reference.get("prompt_tokens_rep0") or {}
    pages = sorted(set(mine) | set(theirs))
    return {
        page: [mine.get(page), theirs.get(page)]
        for page in pages
        if mine.get(page) is None or mine.get(page) != theirs.get(page)
    }


def gates(
    candidate: dict, reference: dict, quant_reference: dict | None = None
) -> dict:
    """Registered gates G1-G7 of ADR-225 §7; None means not concluded (missing data).

    A reference arm with errors or missing rows cannot set the bar, so the gates that
    compare against it are not concluded; a VRAM peak that was never observed is not 0.
    """
    reasons = []
    ref_gap = incomplete(reference)
    if ref_gap:
        reasons.append(ref_gap)
    peak = candidate["resources"].get("peak_process_vram_mib")
    samples = candidate["resources"].get(
        "vram_matched_samples", candidate["resources"].get("vram_samples")
    )
    vram_seen = (
        isinstance(peak, (int, float)) and peak > 0 and (samples is None or samples > 0)
    )
    if not vram_seen:
        reasons.append("vram_not_observed")
    latency_ok = latency_complete(candidate) and latency_complete(reference)
    if not latency_ok and not ref_gap:
        reasons.append("latency_samples_incomplete")
    result = {
        "G1_diacritics": None
        if ref_gap
        else _ge(candidate["dia_acc"], reference["dia_acc"], DIA_MARGIN),
        "G2_tables": (
            None
            if ref_gap
            or None
            in (
                candidate["teds_product_mean"],
                reference["teds_product_mean"],
                candidate["teds_struct_product_mean"],
                reference["teds_struct_product_mean"],
            )
            else candidate["teds_product_mean"] >= reference["teds_product_mean"]
            and candidate["teds_struct_product_mean"]
            >= reference["teds_struct_product_mean"]
        ),
        "G3_no_empty_or_invented": _g3(candidate),
        "G4_latency_p95": (
            None
            if ref_gap
            or not latency_ok
            or None in (candidate["latency_p95_s"], reference["latency_p95_s"])
            else candidate["latency_p95_s"] < reference["latency_p95_s"]
        ),
        "G5_vram": peak <= VRAM_GATE_MIB if vram_seen else None,
        "G6_cer": (
            None
            if ref_gap or None in (candidate["cer"], reference["cer"])
            else candidate["cer"] <= reference["cer"] + CER_MARGIN
        ),
    }
    if candidate["arm"] in QUANT_ARMS:
        result["G7_quantization"] = _g7(candidate, quant_reference, reasons)
    values = list(result.values())
    if any(v is False for v in values):
        verdict = "fail"
    elif any(v is None for v in values):
        verdict = "not_concluded"
    else:
        verdict = "pass_r1"
    result["verdict"] = verdict
    result["reasons"] = reasons
    return result


def _g3(candidate: dict):
    """G3: any run-time error, rep-0 missing page, empty or invented page fails; a missing
    later repetition with no failure is not concluded."""
    failed = (
        candidate["missing"]
        or candidate["errors"]
        or candidate["empty_nonblank"]
        or candidate["invented_nonblank"]
        or candidate["invented_blank"]
    )
    if failed:
        return False
    return None if candidate.get("missing_rows", 0) else True


def _g7(candidate: dict, quant_reference: dict | None, reasons: list):
    if quant_reference is None:
        reasons.append("quant_reference_missing")
        return None
    gap = incomplete(quant_reference)
    if gap:
        reasons.append(gap)
        return None
    mismatch = preprocessing_mismatch(candidate, quant_reference)
    if mismatch:
        reasons.append(
            "preprocessing_mismatch "
            + json.dumps(mismatch, ensure_ascii=False, sort_keys=True)
        )
        return None
    if None in (
        candidate["dia_acc"],
        quant_reference["dia_acc"],
        candidate["cer"],
        quant_reference["cer"],
    ):
        return None
    return (
        _ge(candidate["dia_acc"], quant_reference["dia_acc"], DIA_MARGIN) is True
        and candidate["cer"] <= quant_reference["cer"] + CER_MARGIN
    )


def evaluate(arm_files: list[dict], cases: list[dict]) -> dict:
    """Summaries of every arm plus gates of every candidate against the reference arm."""
    summaries = {f["arm"]: summarize(f, cases) for f in arm_files}
    report = {"summaries": summaries, "gates": {}}
    reference = summaries.get(REFERENCE_ARM)
    for arm in CANDIDATE_ARMS:
        if arm in summaries:
            report["gates"][arm] = (
                gates(summaries[arm], reference, summaries.get(QUANT_REFERENCE))
                if reference
                else {"verdict": "not_concluded", "reasons": ["reference_arm_missing"]}
            )
    return report


def fmt(value, digits=4):
    if value is None:
        return "n/a"
    if isinstance(value, float):
        return f"{value:.{digits}f}"
    return str(value)


def markdown(report: dict) -> str:
    """Compact Markdown table of the summaries and gates (for the dev log and ADR result section)."""
    lines = [
        "| Arm | CER | CER bỏ dấu | WER | Dấu đúng | TEDS SP | TEDS-struct SP | TEDS span | TEDS-struct span | Rỗng | Bịa | Lỗi | p50 s | p95 s | VRAM MiB |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for arm, s in report["summaries"].items():
        lines.append(
            f"| {arm} | {fmt(s['cer'])} | {fmt(s['cer_base'])} | {fmt(s['wer'])} | "
            f"{s['dia_correct']}/{s['dia_total']} | {fmt(s['teds_product_mean'], 3)} | "
            f"{fmt(s['teds_struct_product_mean'], 3)} | {fmt(s['teds_mean'], 3)} | {fmt(s['teds_struct_mean'], 3)} | "
            f"{s['empty_nonblank']} | {s['invented_nonblank'] + s['invented_blank']} | {s['errors']} | "
            f"{fmt(s['latency_p50_s'], 2)} | {fmt(s['latency_p95_s'], 2)} | "
            f"{fmt(s['resources'].get('peak_process_vram_mib'))} |"
        )
    if report["gates"]:
        keys = list(
            dict.fromkeys(
                k for gate in report["gates"].values() for k in gate if k != "reasons"
            )
        )
        lines += [
            "",
            "| Candidate | " + " | ".join(keys) + " |",
            "|---" * (1 + len(keys)) + "|",
        ]
        for arm, gate in report["gates"].items():
            lines.append(
                f"| {arm} | " + " | ".join(str(gate.get(k, "-")) for k in keys) + " |"
            )
        for arm, gate in report["gates"].items():
            for reason in gate.get("reasons", []):
                lines.append(f"- {arm}: {reason}")
    return "\n".join(lines)
