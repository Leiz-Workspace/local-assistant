"""Finite M-only real-CORE experiment launcher.

This script is intentionally not a service launcher. It requires an already-running
CORE endpoint and never executes or auto-fetches a tool; host execution remains a
separate, fail-closed concern. Use --dry-run to inspect payload plans without I/O.
"""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path

from benchmarks.tool_policy.core_adapter import PROMPT_ARMS, RealCoreAdapter
from benchmarks.tool_policy.corpus import corpus


async def run(args: argparse.Namespace) -> int:
    cases = tuple(case for case in corpus() if case.stratum == "M")
    if args.language:
        cases = tuple(case for case in cases if case.language == args.language)
    adapter = RealCoreAdapter(
        base_url=args.base_url, model=args.model, timeout=args.timeout
    )
    rows = []
    for case in cases:
        for arm in PROMPT_ARMS:
            remaining = case.oracle_tools
            history: list[str] = []
            outputs = []
            if args.dry_run:
                rows.append(
                    {
                        "case_id": case.case_id,
                        "arm": arm,
                        "payload": adapter._payload(case, remaining=remaining, arm=arm),
                    }
                )
                continue
            for step in range(2):
                result = await adapter.action(
                    case,
                    remaining=remaining,
                    history=tuple(history),
                    arm=arm,
                    observation=(outputs[-1] if outputs else None),
                )
                outputs.append(
                    json.dumps(result.raw_action, ensure_ascii=False, sort_keys=True)
                )
                action = result.raw_action.get("action", {}).get("call", {})
                tool = action.get("tool")
                if tool not in remaining:
                    break
                history.append(tool)
                remaining = tuple(name for name in remaining if name != tool)
            rows.append(
                {
                    "case_id": case.case_id,
                    "language": case.language,
                    "arm": arm,
                    "actions": outputs,
                    "oracle": list(case.oracle_tools),
                }
            )
    text = (
        json.dumps(
            {"config": str(args.config), "dry_run": args.dry_run, "rows": rows},
            ensure_ascii=False,
            indent=2,
        )
        + "\n"
    )
    if args.output:
        args.output.write_text(text, encoding="utf-8")
    else:
        print(text, end="")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--config", type=Path, default=Path("configs/tpe2-m-only-real-core.json")
    )
    parser.add_argument("--base-url", default="http://127.0.0.1:8080")
    parser.add_argument("--model", default="qwen3.5-9b-core")
    parser.add_argument("--language", choices=("vi", "en"))
    parser.add_argument("--timeout", type=float, default=120.0)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--dry-run", action="store_true")
    return asyncio.run(run(parser.parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())
