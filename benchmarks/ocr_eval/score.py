"""Aggregate ADR-225 arm outputs into per-arm summaries and the registered §7 gates."""

from __future__ import annotations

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


def nearest_rank(values, q):
    """Nearest-rank percentile; None for an empty list."""
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(0, math.ceil(q * len(ordered)) - 1)]


def summarize(arm_file: dict, cases: list[dict]) -> dict:
    """Score repetition 0 of every page; latency over every successful repetition."""
    arm = arm_file["arm"]
    by_key = {(row["id"], row.get("rep", 0)): row for row in arm_file["results"]}
    rows, errors, missing = [], 0, 0
    for case in cases:
        result = by_key.get((case["id"], 0))
        if result is None:
            missing += 1
            raw, fmt = "", "plain"
        else:
            raw, fmt = result.get("raw") or "", result.get("fmt", "plain")
            errors += bool(result.get("error"))
        row = score_page(case, raw, fmt)
        row.update(id=case["id"], part=case["part"], category=case["category"])
        if result is not None:
            row["finish_reason"] = result.get("finish_reason")
            row["error"] = result.get("error")
        rows.append(row)
    text_rows = [r for r in rows if not r["blank"]]
    table_rows = [r for r in text_rows if "teds" in r]
    latencies = [
        r["latency_s"]
        for r in arm_file["results"]
        if r.get("latency_s") is not None and not r.get("error")
    ]
    reps = {}
    for row in arm_file["results"]:
        reps.setdefault(row["id"], set()).add(row.get("raw") or "")
    summary = {
        "arm": arm,
        "pages": len(rows),
        "missing": missing,
        "errors": errors,
        "truncated": sum(1 for r in rows if r.get("finish_reason") == "length"),
        **text_metrics(text_rows),
        "teds_mean": mean(r["teds"] for r in table_rows),
        "teds_struct_mean": mean(r["teds_struct"] for r in table_rows),
        "grid_mean": mean(
            r["grid"] if r["grid"] is not None else 0.0 for r in table_rows
        ),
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
        "rows": rows,
    }
    return summary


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


def gates(
    candidate: dict, reference: dict, quant_reference: dict | None = None
) -> dict:
    """Registered gates G1-G7 of ADR-225 §7; None means not concluded (missing data)."""
    peak = candidate["resources"].get("peak_process_vram_mib")
    result = {
        "G1_diacritics": _ge(candidate["dia_acc"], reference["dia_acc"], DIA_MARGIN),
        "G2_tables": (
            None
            if None in (candidate["teds_mean"], reference["teds_mean"])
            else candidate["teds_mean"] >= reference["teds_mean"]
            and candidate["teds_struct_mean"] >= reference["teds_struct_mean"]
        ),
        "G3_no_empty_or_invented": (
            candidate["missing"] == 0
            and candidate["errors"] == 0
            and candidate["empty_nonblank"] == 0
            and candidate["invented_nonblank"] == 0
            and candidate["invented_blank"] == 0
        ),
        "G4_latency_p95": (
            None
            if None in (candidate["latency_p95_s"], reference["latency_p95_s"])
            else candidate["latency_p95_s"] < reference["latency_p95_s"]
        ),
        "G5_vram": None if peak is None else peak <= VRAM_GATE_MIB,
        "G6_cer": (
            None
            if None in (candidate["cer"], reference["cer"])
            else candidate["cer"] <= reference["cer"] + CER_MARGIN
        ),
    }
    if candidate["arm"] in QUANT_ARMS:
        if quant_reference is None:
            result["G7_quantization"] = None
        else:
            result["G7_quantization"] = (
                _ge(candidate["dia_acc"], quant_reference["dia_acc"], DIA_MARGIN)
                is True
                and candidate["cer"] is not None
                and quant_reference["cer"] is not None
                and candidate["cer"] <= quant_reference["cer"] + CER_MARGIN
            )
    values = list(result.values())
    if any(v is False for v in values):
        verdict = "fail"
    elif any(v is None for v in values):
        verdict = "not_concluded"
    else:
        verdict = "pass_r1"
    result["verdict"] = verdict
    return result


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
                else {"verdict": "not_concluded", "reason": "reference_arm_missing"}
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
        "| Arm | CER | CER bỏ dấu | WER | Dấu đúng | TEDS | TEDS-struct | Rỗng | Bịa | p50 s | p95 s | VRAM MiB |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for arm, s in report["summaries"].items():
        lines.append(
            f"| {arm} | {fmt(s['cer'])} | {fmt(s['cer_base'])} | {fmt(s['wer'])} | "
            f"{s['dia_correct']}/{s['dia_total']} | {fmt(s['teds_mean'], 3)} | {fmt(s['teds_struct_mean'], 3)} | "
            f"{s['empty_nonblank']} | {s['invented_nonblank'] + s['invented_blank']} | "
            f"{fmt(s['latency_p50_s'], 2)} | {fmt(s['latency_p95_s'], 2)} | "
            f"{fmt(s['resources'].get('peak_process_vram_mib'))} |"
        )
    if report["gates"]:
        keys = list(dict.fromkeys(k for gate in report["gates"].values() for k in gate))
        lines += [
            "",
            "| Candidate | " + " | ".join(keys) + " |",
            "|---" * (1 + len(keys)) + "|",
        ]
        for arm, gate in report["gates"].items():
            lines.append(
                f"| {arm} | " + " | ".join(str(gate.get(k, "-")) for k in keys) + " |"
            )
    return "\n".join(lines)
