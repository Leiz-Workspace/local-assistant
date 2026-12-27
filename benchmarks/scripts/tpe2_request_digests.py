"""Compute SHA-256 digests of every TPE-2 decision request along the oracle path (ADR-209 §12.1).

For each of the 700 runner cases (every stratum of ``tpe2_production_o2``) the real
``AgentLoop`` drives the real ``ToolRegistry`` catalog with recorded tool results, and a
deterministic oracle stands in for CORE: it calls the case's oracle tools in order, then
answers. Each decision step is digested as

    sha256(json.dumps([content, schema, [sha256(e) for e in evidence], decision_tokens],
                      sort_keys=True, ensure_ascii=False))

where ``content``, ``schema`` and ``evidence`` are exactly what ``build_action_request``
returns for that step. The committed fixture was generated from untouched origin/production
code; ``benchmarks/tests/test_tpe2_request_identity_p4.py`` recomputes it with every new
capability switched on and requires equality.

Usage: ``uv run --no-sync python -m benchmarks.scripts.tpe2_request_digests --write``.
Nothing here touches the network, services or files outside the fixture path.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import re
import sys
from datetime import UTC, datetime
from pathlib import Path

from apps.harness.inference import (
    build_action_request,
    decision_tokens,
    refused_link_verb,
    unread_check_needed,
)
from benchmarks.scripts import tpe2_production_o2 as runner
from src.application.services.agent_loop import AgentError, AgentLoop

FIXTURE = (
    Path(__file__).resolve().parents[1] / "fixtures" / "tpe2_request_digests_p4.json"
)
ALL_STRATA = runner.STRATA + runner.CREATE_STRATA + runner.EXTRA_STRATA
NOW = datetime(2026, 12, 3, 9, 0, tzinfo=UTC)
URL = re.compile(r"https://[^\s)\]>\"']+")


def oracle_args(case, position, tool):
    """Return the case's recorded oracle arguments, or fixed host-valid ones."""
    if position < len(case.oracle_args) and case.oracle_tools[position] == tool:
        recorded = case.oracle_args[position]
        if isinstance(recorded, dict):
            return dict(recorded)
    prompt = runner.prompt_for(case)
    if tool == "web.fetch":
        found = URL.search(case.prompt)
        return {"url": found.group(0) if found else runner.SEARCH_URL}
    if tool == "web.search":
        return {"query": case.prompt[:200]}
    if tool in {"knowledge.search", "file.search"}:
        return {"query": case.prompt[:200]}
    if tool == "file.outline":
        return {"file_id": runner.FIXTURE_FILE_ID}
    if tool == "file.read_range":
        return {"file_id": runner.FIXTURE_FILE_ID, "unit": "line", "start": 1}
    if tool == "file.grep":
        return {"file_id": runner.FIXTURE_FILE_ID, "pattern": "Ba Be"}
    if tool == "calc":
        return {"expression": "2+2"}
    if tool in {"image.generate", "music.generate"}:
        return {"prompt": case.prompt[:900]}
    if tool.startswith(("doc.", "sheet.", "deck.", "file.create_")):
        return {"request": prompt[:3900]}
    return {}


def step_digest(content, schema, evidence, tokens):
    """Digest one decision request exactly as ADR-209 §12.1 defines it."""
    body = json.dumps(
        [content, schema, [hashlib.sha256(e).hexdigest() for e in evidence], tokens],
        sort_keys=True,
        ensure_ascii=False,
    )
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


class OracleInference:
    """Stand in for CORE: record each decision request, then call the next oracle tool."""

    def __init__(self, case):
        self.case = case
        self.calls = 0
        self.digests = []

    async def action(
        self,
        messages,
        *,
        catalog=(),
        observations=(),
        action_history=(),
        skill_catalog=(),
        attachments=None,
        **options,
    ):
        if attachments is None:
            attachments = options.get("evidence") or ()
        # The unread-link check is a separate CORE call; the oracle answers it like the
        # pattern does, else "read", so the step request stays deterministic.
        refused = unread_check_needed(
            messages, catalog, action_history
        ) and refused_link_verb(messages)
        content, schema, evidence = build_action_request(
            messages,
            catalog=catalog,
            observations=list(observations),
            action_history=action_history,
            skill_catalog=skill_catalog,
            attachments=list(attachments),
            thought=options.get("thought") is True,
            recency=options.get("recency") is True,
            refused=refused,
        )
        self.digests.append(
            step_digest(content, schema, evidence, decision_tokens(catalog))
        )
        tools = runner.expected_tools(self.case) or ()
        if self.calls < len(tools):
            tool = tools[self.calls]
            args = oracle_args(self.case, self.calls, tool)
            self.calls += 1
            return json.dumps({"action": {"call": {"tool": tool, "args": args}}})
        return json.dumps({"action": {"answer": {"text": "ok"}}})


def default_registry(case, history):
    """Build the runner's production registry for one case."""
    return runner.case_registry(case, history=history)


async def case_digests(case, registry_factory=default_registry, options=None):
    """Return the ordered step digests and the end state of one case's oracle path.

    ``options`` adds loop run options (ADR-210 P5 identity: the skill catalog rows a turn
    with ASSISTANT_SKILL_CATALOG=1 passes); None keeps the measured call.
    """
    history = runner.CONTEXT_HISTORY.get(case.case_id, [])
    registry = registry_factory(case, history)
    inference = OracleInference(case)
    loop = AgentLoop(inference, registry, mode="auto", max_steps=4, timeout=60)
    try:
        await loop.run(
            [*history, {"role": "user", "content": runner.prompt_for(case)}],
            now=NOW,
            **(options or {}),
        )
        end = "answer"
    except AgentError as error:
        end = error.code
    return {"steps": inference.digests, "end": end}


def all_cases():
    """Every runner case of every stratum, in runner order."""
    return runner.select_cases(ALL_STRATA)


async def compute(registry_factory=default_registry, options=None):
    """Return the digest record of every runner case."""
    return {
        case.case_id: await case_digests(case, registry_factory, options)
        for case in all_cases()
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--write", action="store_true", help="write the fixture")
    parser.add_argument("--source", default="origin/production")
    args = parser.parse_args(argv)
    cases = asyncio.run(compute())
    record = {"schema": 1, "source": args.source, "cases": cases}
    if args.write:
        FIXTURE.write_text(
            json.dumps(record, indent=1, sort_keys=True) + "\n", encoding="utf-8"
        )
    steps = sum(len(item["steps"]) for item in cases.values())
    print(f"cases={len(cases)} steps={steps}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
