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


# Host-recorded search observation for M cases: one public result whose URL is the oracle
# fetch target. The model still has to decide to fetch and copy the URL itself.
M_SEARCH_OBSERVATION = (
    "[S1] Ba Be Lake - public overview page\n"
    "URL: https://example.com/public\n"
    "Ba Be Lake is a natural freshwater lake in Bac Kan province, Vietnam."
)
OBSERVATION_MODES = ("recorded", "legacy_model_action")


def step_observation(mode, outputs, tool):
    """Return the untrusted observation shown before the next action, or None at step 0."""
    if not outputs:
        return None
    if mode == "legacy_model_action":
        # Historical runs echoed the model's own previous action JSON as the observation.
        return outputs[-1]
    if tool == "web.search":
        return M_SEARCH_OBSERVATION
    return "No recorded observation for this tool."


async def run(args: argparse.Namespace) -> int:
    cases = tuple(case for case in corpus() if case.stratum == "M")
    if args.language:
        cases = tuple(case for case in cases if case.language == args.language)
    adapter = RealCoreAdapter(
        base_url=args.base_url, model=args.model, timeout=args.timeout
    )
    rows = []
    for case in cases:
        for arm in args.arms or PROMPT_ARMS:
            remaining = case.oracle_tools
            history: list[str] = []
            outputs = []
            last_tool = None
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
                    observation=step_observation(args.observation, outputs, last_tool),
                )
                outputs.append(
                    json.dumps(result.raw_action, ensure_ascii=False, sort_keys=True)
                )
                action = result.raw_action.get("action", {}).get("call", {})
                tool = action.get("tool")
                if tool not in remaining:
                    break
                last_tool = tool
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
            {
                "config": str(args.config),
                "dry_run": args.dry_run,
                "observation": args.observation,
                "rows": rows,
            },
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
    parser.add_argument("--arms", nargs="+", choices=PROMPT_ARMS)
    parser.add_argument("--observation", choices=OBSERVATION_MODES, default="recorded")
    return asyncio.run(run(parser.parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())
