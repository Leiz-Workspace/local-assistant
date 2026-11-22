"""Offline-safe HAR-006 v4 command shell; production phases are added by later units."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from benchmarks import context_har006_v4_common as common
from benchmarks.context_har006_v4_gates import check_spec_ready
from benchmarks.har006_v4_corpus import generator
from benchmarks.context_har006_v4_records import authorize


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
    parser.add_argument("--authorization", type=Path)
    parser.add_argument("--attempt", type=int)
    parser.add_argument("--kind", choices=("seed", "restart"))
    parser.add_argument("--text-file", type=Path)
    parser.add_argument("--received-at")
    parser.add_argument("--a")
    parser.add_argument("--b2")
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
        if args.kind:
            if not all(
                (
                    args.root,
                    args.text_file,
                    args.received_at,
                    args.a,
                    args.b2,
                    args.attempt,
                )
            ):
                result = {"status": "REFUSED", "code": "authorization_missing"}
            else:
                result = authorize(
                    args.root,
                    kind=args.kind,
                    attempt=args.attempt,
                    text_file=args.text_file,
                    received_at=args.received_at,
                    a=args.a,
                    b2=args.b2,
                )
        elif args.authorization is None and args.root is None:
            result = {"status": "REFUSED", "code": "authorization_missing"}
        elif args.window:
            result = {
                "status": "REFUSED",
                "code": "native_window_requires_authorization",
                "window": args.window,
            }
        elif args.compare:
            result = {"status": "REFUSED", "code": "compare_not_final"}
        elif args.rescore:
            result = {
                "status": "RESCORE_FAILED",
                "mismatches": ["runner_not_implemented"],
            }
        else:
            result = {"status": "NOT_IMPLEMENTED", "action": "requested"}
    print(json.dumps(result, sort_keys=True))
    return 0 if result.get("status") in {"PASS", "NOT_IMPLEMENTED"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
