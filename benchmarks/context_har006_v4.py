"""Offline-safe HAR-006 v4 command shell; production phases are added by later units."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from benchmarks import context_har006_v4_common as common
from benchmarks.context_har006_v4_gates import check_spec_ready
from benchmarks.har006_v4_corpus import generator


def plan(*, repo=None, preview_seeds=0, assets=None):
    spec = generator.load_spec()
    problems = []
    try:
        check_spec_ready(
            Path(repo or Path.cwd()) / "benchmarks/har006_v4_corpus/spec.json"
        )
    except common.Refusal as error:
        problems.append(error.detail or error.code)
    return {
        "schema": "har006-v4-plan/1",
        "status": "PASS" if not problems else "FAIL",
        "problems": problems,
        "preview_seeds": preview_seeds,
        "spec_sha256": common.digest(spec),
    }


def parser():
    parser = argparse.ArgumentParser(prog="context_har006_v4")
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--plan", action="store_true")
    action.add_argument("--oc-check", action="store_true")
    action.add_argument("--window", choices=("A", "B"))
    action.add_argument("--compare", action="store_true")
    action.add_argument("--rescore", action="store_true")
    parser.add_argument("--root", type=Path)
    parser.add_argument("--preview-seeds", type=int, default=0)
    parser.add_argument("--assets", type=Path)
    return parser


def main(argv=None):
    args = parser().parse_args(argv)
    if args.plan:
        result = plan(
            repo=Path.cwd(), preview_seeds=args.preview_seeds, assets=args.assets
        )
    elif args.oc_check:
        from benchmarks.context_har006_v4_oc import run

        result = run(
            repo=Path.cwd(),
            protocol_text=Path("docs/HAR006_V4_PROTOCOL.md").read_text(),
        )
    else:
        result = {"status": "NOT_IMPLEMENTED", "action": "window/compare/rescore"}
    print(json.dumps(result, sort_keys=True))
    return 0 if result.get("status") in {"PASS", "NOT_IMPLEMENTED"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
