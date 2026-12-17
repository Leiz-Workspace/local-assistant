"""Every Google tool that creates, edits, sends or deletes needs the owner's approval.

The owner's rule (2026-12-17): no Google action other than a read runs without the user
approving its card. Pinned at the two places that could break it: a chat turn's runtime
refuses every non-read tool, and only the owner's approve route calls execute_approved.
"""

import ast
import asyncio
from pathlib import Path

import pytest

from src.application.services.connectors import ConnectorError
from tests.test_google_write_tools import FakeGoogle, full_runtime

ROOT = Path(__file__).resolve().parents[1]


def action_tools():
    manifest = full_runtime(FakeGoogle()).manifest
    return [tool.name for tool in manifest.tools if tool.effect != "R"]


def test_the_full_manifest_has_create_edit_send_and_delete_tools():
    manifest = full_runtime(FakeGoogle()).manifest
    effects = {tool.effect for tool in manifest.tools if tool.effect != "R"}
    assert effects == {"A", "W", "X"}


@pytest.mark.parametrize("name", action_tools())
def test_a_chat_turn_never_runs_a_non_read_google_tool(name):
    google = FakeGoogle()
    runtime = full_runtime(google)

    async def attempt():
        turn = runtime.turn(runtime.owner)
        try:
            with pytest.raises(ConnectorError) as refused:
                await turn.execute(runtime.owner, name, {})
            return refused.value.code
        finally:
            await turn.close()

    assert asyncio.run(attempt()) == "connector_not_allowed"
    assert google.requests == []


def test_only_the_owner_approve_route_calls_execute_approved():
    callers = []
    for base in ("apps", "src"):
        for path in sorted((ROOT / base).rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                for inner in ast.walk(node):
                    if (
                        isinstance(inner, ast.Call)
                        and isinstance(inner.func, ast.Attribute)
                        and inner.func.attr == "execute_approved"
                    ):
                        callers.append((str(path.relative_to(ROOT)), node.name))
    # ast.walk visits nested functions too; keep each (file, function) once.
    assert sorted(set(callers)) == [
        ("apps/harness/connector_routes.py", "approve_connector_action")
    ]
