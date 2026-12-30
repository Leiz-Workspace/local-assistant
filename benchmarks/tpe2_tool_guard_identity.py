"""Whether ASSISTANT_RAG_TOOL_GUARD changes any byte of the TPE-2-O3 requests (dry, offline).

Runs the 400 registered TPE-2-O3 cases (``tpe2_production_o2``, strata N S I M A R J L PR QR)
twice through the real ``ProductInference.agent_call``, the O3 loop and the production
catalog, once with the switch unset and once with it on, over a fake llama-server that keeps
every request body. Two fixed policies answer the steps:

* ``oracle``: the calls the case expects, one per step (PR and QR: all in the first step);
* ``retrieval``: ``file.search`` or ``knowledge.search`` first in every case that offers one,
  the only tools the guard touches, then an answer.

The TPE-2 registry answers every tool from a recorded fixture, so the guarded code
(``ToolRegistry._guarded_search``) is never entered; the report counts its entries and
compares the two request streams byte for byte. No service is contacted.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import os
import sys
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from benchmarks.rag_s0_tool_path import (  # noqa: E402
    TOOL_GUARD_ENV,
    tool_guard_switch,
)
from benchmarks.scripts import tpe2_production_o2 as tpe2  # noqa: E402

STRATA = ("N", "S", "I", "M", "A", "R", "J", "L", "PR", "QR")
SEARCH_TOOLS = ("file.search", "knowledge.search")
ANSWER = "TPE2-FAKE-ANSWER"
POLICIES = ("oracle", "retrieval")


class FakeServer:
    """A llama-server stand-in: records each request and answers by the case's policy."""

    def __init__(self, model_id, policy):
        self.model_id, self.policy = model_id, policy
        self.case = None
        self.requests = []

    def handle(self, request):
        """Serve /v1/models, /apply-template, /tokenize and /v1/chat/completions."""
        body = request.content
        self.requests.append((self.case.case_id, request.url.path, body))
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": self.model_id}]})
        if request.url.path == "/apply-template":
            return httpx.Response(200, json={"prompt": body.decode("utf-8")})
        if request.url.path == "/tokenize":
            words = json.loads(body)["content"].split()
            return httpx.Response(200, json={"tokens": list(range(len(words)))})
        payload = json.loads(body)
        steps = sum(m["role"] == "assistant" for m in payload["messages"])
        calls = self.calls(payload, steps)
        message = {"role": "assistant", "content": None if calls else ANSWER}
        if calls:
            message["tool_calls"] = [
                {
                    "id": str(n),
                    "type": "function",
                    "function": {"name": name, "arguments": json.dumps(args)},
                }
                for n, (name, args) in enumerate(calls)
            ]
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": message,
                        "finish_reason": "tool_calls" if calls else "stop",
                    }
                ],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1},
            },
        )

    def calls(self, payload, step):
        """The calls of one step; an empty list ends the turn with the fixed answer."""
        offered = [tool["function"]["name"] for tool in payload.get("tools") or ()]
        if self.policy == "retrieval":
            search = next((name for name in SEARCH_TOOLS if name in offered), None)
            if step or search is None:
                return []
            return [(search, {"query": self.case.prompt[:200]})]
        wanted = list(zip(self.case.oracle_tools, self.case.oracle_args, strict=False))
        if self.case.stratum in tpe2.O3_PR_STRATA:
            # The parallel cases name their tools only: one query each, in one step.
            chosen = [
                (name, {"query": f"{self.case.prompt[:200]} ({number})"})
                for number, name in enumerate(self.case.oracle_tools, 1)
                if step == 0
            ]
        else:
            chosen = wanted[step : step + 1]
        # The attached file's id is in the user's text, not in the frozen arguments.
        chosen = [
            (name, {**args, "file_id": tpe2.FIXTURE_FILE_ID})
            if name.startswith("file.")
            else (name, args)
            for name, args in chosen
        ]
        return [(name, args) for name, args in chosen if name in offered]


async def run_arm(cases, policy, guard, counter):
    """One pass over the cases; returns (requests, rows without their timings)."""
    from apps.api.core.model_config import get_model_profile
    from apps.harness.inference import ProductInference

    server = FakeServer(get_model_profile("core")["model_id"], policy)
    inference = ProductInference(
        profile="core", transport=httpx.MockTransport(server.handle)
    )
    original = tpe2.ToolRegistry._guarded_search

    async def counted(self, *args, **kwargs):
        counter["guarded_searches"] += 1
        return await original(self, *args, **kwargs)

    rows = []
    tpe2.ToolRegistry._guarded_search = counted
    try:
        with tool_guard_switch(guard):
            for case in cases:
                server.case = case
                rows.append(await tpe2.run_case(inference, case, timeout=120.0))
    finally:
        tpe2.ToolRegistry._guarded_search = original
    return server.requests, [{**row, "seconds": 0.0} for row in rows]


def digest(requests):
    """SHA-256 over every request (case, path, body), in order."""
    total = hashlib.sha256()
    for case_id, path, body in requests:
        for part in (case_id.encode(), path.encode(), body):
            total.update(len(part).to_bytes(8, "big") + part)
    return total.hexdigest()


async def compare(cases, policy):
    """The two request streams of one policy, and what differs between them."""
    counter = {"guarded_searches": 0}
    off, off_rows = await run_arm(cases, policy, False, counter)
    on, on_rows = await run_arm(cases, policy, True, counter)
    differing = sorted(
        {a[0] for a, b in zip(off, on, strict=False) if a != b}
        | {item[0] for item in off[len(on) :] + on[len(off) :]}
    )
    executed = [name for row in on_rows for name in row["executed"]]
    return {
        "cases": len(cases),
        "requests": {"off": len(off), "on": len(on)},
        "completions": sum(path.endswith("completions") for _, path, _ in on),
        "sha256": {"off": digest(off), "on": digest(on)},
        "differing_cases": differing,
        "same_rows": off_rows == on_rows,
        "searches_executed": sum(name in SEARCH_TOOLS for name in executed),
        "guarded_searches": counter["guarded_searches"],
        "errors": sorted({row["code"] for row in on_rows if row["code"]}),
        "completed": sum(row["completed"] for row in on_rows),
        "o3_gates": tpe2.o3_verdict(on_rows, identity=tpe2.request_identity()),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--limit", type=int, default=0, help="cases per stratum")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.ERROR)
    if os.environ.get(TOOL_GUARD_ENV):
        raise SystemExit(f"env_set:{TOOL_GUARD_ENV}")
    cases = tpe2.limit_cases(tpe2.select_cases(STRATA), args.limit)
    report = {policy: asyncio.run(compare(cases, policy)) for policy in POLICIES}
    print(json.dumps(report, indent=2))
    same = all(not item["differing_cases"] for item in report.values())
    return 0 if same else 1


if __name__ == "__main__":
    raise SystemExit(main())
