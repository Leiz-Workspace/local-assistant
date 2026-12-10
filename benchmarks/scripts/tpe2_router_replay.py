"""Replay recorded step-0 router outputs over the 700 TPE-2 cases (ADR-210 §13.1, R11).

Given the router answer recorded for each case (a ``--router on`` runner result, or a plain
``{"routes": {case_id: raw answer or null}}`` file), rebuild every case's decision requests
with that route applied and list exactly which cases would change bytes against
``benchmarks/fixtures/tpe2_request_digests_p4.json``. Every other P5 component is present
and inert (empty skill library, transform tools ready without a source), as in
``benchmarks/tests/test_tpe2_request_identity_p5.py``.

This is a software report about request bytes, not a model-quality measurement. It never
calls CORE.

    uv run --no-sync python -m benchmarks.scripts.tpe2_router_replay \
        --routes data/evaluations/tpe2-p5-<date>/a3.json --output replay.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

from benchmarks.scripts import tpe2_production_o2 as runner
from benchmarks.scripts import tpe2_request_digests as digests
from src.application.services.capability_router import Route, parse_route
from src.application.services.code_intent import code_intent
from src.infrastructure.code_sandbox import CodePolicy

READY_RUNNER = SimpleNamespace(ready=True, reason="ready", policy=CodePolicy())


class EmptyLibrary:
    """The skill library wired with no skill in any root."""

    def entries(self, owner, workspace_id):
        return ()

    def get(self, owner, workspace_id, scope, name):
        from src.application.ports.skill_source import SkillLibraryError

        raise SkillLibraryError("skill_not_found")

    def read_file(self, owner, workspace_id, scope, name, path, offset):
        from src.application.ports.skill_source import SkillLibraryError

        raise SkillLibraryError("skill_not_found")


def inert_inputs(case, library=None, *, sources=()) -> dict:
    """The P5 registry inputs of a production turn with every flag on and nothing to use."""
    from src.application.services.transform_intent import (
        TransformTools,
        transform_intent,
    )
    from src.infrastructure.skill_library import skill_view

    library = library or EmptyLibrary()
    view = skill_view(library.entries(runner.OWNER, None), source=library)
    return {
        "skill_view": None if view.empty else view,
        "transform_tools": TransformTools(convert=True, edit=True),
        "transform_sources": tuple(sources),
        "transform_intent": transform_intent(runner.prompt_for(case), sources)
        if sources
        else None,
    }


def p5_registry(case, history, *, inputs=None, route=None):
    """The runner registry of one case with the P4 capabilities, the P5 inputs and a route."""
    inputs = inert_inputs(case) if inputs is None else inputs
    registry = runner.case_registry(
        case, history=history, p5_inputs=inputs, route=route
    )
    creation = getattr(registry, "creation", None)
    registry.code_runner = READY_RUNNER
    # As the P4 identity test; a route can only OR into this.
    registry.code_requested = registry.code_requested or code_intent(
        runner.prompt_for(case),
        creating=bool(getattr(creation, "requested", None)),
    )
    registry.rag_scope = ()
    registry.workspace_tools = None
    registry._specs = registry._build()
    return registry


def recorded_routes(record: dict) -> dict[str, Route | None]:
    """Read the routes of a runner result (``rows``) or a ``{"routes": {...}}`` file.

    A raw answer is parsed against the case's own enum exactly as production does, so an
    answer outside it is no route. A runner row carries its parsed group already.
    """
    cases = {case.case_id: case for case in digests.all_cases()}
    routes: dict[str, Route | None] = {}
    if "rows" in record:
        for row in record["rows"]:
            if row["case_id"] not in cases:
                continue
            group = row.get("router_group")
            routes[row["case_id"]] = (
                Route(group, bool(row.get("router_deliberate"))) if group else None
            )
        return routes
    for case_id, raw in record.get("routes", {}).items():
        case = cases.get(case_id)
        if case is None:
            continue
        if raw is None:
            routes[case_id] = None
            continue
        groups = runner.router_groups_for(inert_inputs(case))
        try:
            routes[case_id] = parse_route(
                raw if isinstance(raw, str) else json.dumps(raw), groups
            )
        except ValueError:
            routes[case_id] = None
    return routes


async def replay(routes: dict[str, Route | None]) -> dict:
    """Return the cases whose decision bytes the recorded routes would change."""
    fixture = json.loads(digests.FIXTURE.read_text(encoding="utf-8"))["cases"]
    changed, groups = [], Counter()
    for case in digests.all_cases():
        route = routes.get(case.case_id)
        groups[route.group if route is not None else "no_route"] += 1
        if route is None or route.group == "none":
            continue
        record = await digests.case_digests(
            case,
            lambda case, history, route=route: p5_registry(case, history, route=route),
        )
        if record != fixture[case.case_id]:
            changed.append(
                {"case_id": case.case_id, "stratum": case.stratum, "group": route.group}
            )
    return {
        "kind": "software replay of request bytes (not a model measurement)",
        "fixture": digests.FIXTURE.name,
        "cases": len(fixture),
        "routes_given": len(routes),
        "groups": dict(sorted(groups.items())),
        "changed": changed,
        "changed_by_group": dict(sorted(Counter(i["group"] for i in changed).items())),
        "changed_by_stratum": dict(
            sorted(Counter(i["stratum"] for i in changed).items())
        ),
    }


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--routes", type=Path, required=True)
    parser.add_argument("--output", type=Path)
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    routes = recorded_routes(json.loads(args.routes.read_text(encoding="utf-8")))
    report = asyncio.run(replay(routes))
    text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.output:
        args.output.write_text(text + "\n", encoding="utf-8")
    else:
        sys.stdout.write(text + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
