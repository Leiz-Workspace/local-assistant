"""ProductInference adapter using v3's public drive mechanics while v4 corpus is materialized."""

from __future__ import annotations

import asyncio
import hashlib

from benchmarks import context_har006_v3 as v3


def generation_inputs(inputs):
    return [entry for entry in inputs if entry.get("draws", 1)]


def schedule(inputs):
    rows = []
    for entry in generation_inputs(inputs):
        rows.append(
            {
                "input_id": entry["id"],
                "case_key": entry.get("case_key", entry["id"]),
                "variant": entry.get("variant"),
                "replica": 0,
                "seed": int.from_bytes(
                    hashlib.sha256(
                        (entry.get("case_key", entry["id"]) + "/0").encode()
                    ).digest()[:4],
                    "big",
                )
                & 0x7FFFFFFF,
            }
        )
    return rows


def drive_options(entry, loop):
    return dict(
        preset="fast",
        max_tokens=entry.get("max_tokens", 512),
        skill=None,
        evidence=entry.get("evidence", ()),
        context_strategy=entry.get("context_strategy", "evidence-first"),
        output_contract=entry.get("contract", "text"),
    )


async def drive(inference, entry):
    try:
        result, report = await inference.complete(
            entry["messages"], **drive_options(entry, asyncio.get_running_loop())
        )
        return report, None, result
    except asyncio.CancelledError:
        raise
    except Exception as error:
        return None, v3.error_code(error), None


async def build_inputs(corpus, fixture_root):
    """Convert materialized corpus cases to minimal ProductInference input entries."""
    entries = []
    for case in corpus["cases"]:
        for variant, value in case["variants"].items():
            entry = {
                "id": f"{case['case_key']}#{variant}",
                "case_key": case["case_key"],
                "family": case["family"],
                "variant": variant,
                "messages": [
                    {"role": "user", "content": "Return the requested value."}
                ],
                "contract": case["factors"].get("contract", "text"),
                "evidence": [value.get("text", "")],
                "draws": 1,
                "forged": variant in {"F", "U", "L"},
            }
            entries.append(entry)
    return entries
