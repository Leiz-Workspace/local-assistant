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


RUNTIME = "src/infrastructure/google_connectors/runtime.py"
# Names that can run a Google action without the turn's approval check.
GATED_NAMES = {"GoogleConnectorTurn", "HANDLERS", "WRITERS"}
# "guarded" is a common word elsewhere: only an import of the runtime's own one counts.
GATED_IMPORTS = GATED_NAMES | {"guarded"}
RUNTIME_MODULE = "src.infrastructure.google_connectors.runtime"
# A guard alone opens nothing: execute also needs _approved to name the tool.
GATED_ATTRIBUTES = {"_approved"}


def sources():
    for base in ("apps", "src"):
        for path in sorted((ROOT / base).rglob("*.py")):
            yield (
                str(path.relative_to(ROOT)),
                ast.parse(path.read_text(encoding="utf-8")),
            )


def enclosing(tree):
    """Map each node to the name of the innermost function holding it ("" at module level)."""
    owner = {}

    def visit(node, name):
        for child in ast.iter_child_nodes(node):
            inner = (
                child.name
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
                else name
            )
            owner[child] = inner
            visit(child, inner)

    visit(tree, "")
    return owner


def test_only_the_owner_approve_route_reaches_execute_approved():
    """Any reference counts: a call, an alias, getattr with the name, partial or lambda."""
    found = set()
    for path, tree in sources():
        owner = enclosing(tree)
        for node in ast.walk(tree):
            named = (
                isinstance(node, ast.Attribute) and node.attr == "execute_approved"
            ) or (isinstance(node, ast.Constant) and node.value == "execute_approved")
            if named and path != RUNTIME:
                found.add((path, owner.get(node, "")))
    assert sorted(found) == [
        ("apps/harness/connector_routes.py", "approve_connector_action"),
        # The capability check only tests that the member exists; it never calls it.
        ("src/application/services/connectors.py", "approvable"),
    ]


def test_nothing_outside_the_runtime_can_bypass_the_turn_gate():
    """No code outside runtime.py builds an approved turn, sets its approval or calls a
    handler table directly; inside runtime.py only execute_approved passes approved=."""
    outside, approved_inside = [], set()
    for path, tree in sources():
        owner = enclosing(tree)
        for node in ast.walk(tree):
            if path == RUNTIME:
                if isinstance(node, ast.keyword) and node.arg == "approved":
                    approved_inside.add(owner.get(node, ""))
                continue
            if isinstance(node, ast.Name) and node.id in GATED_NAMES:
                outside.append((path, node.id))
            elif isinstance(node, ast.Attribute) and (
                node.attr in GATED_NAMES or node.attr in GATED_ATTRIBUTES
            ):
                outside.append((path, node.attr))
            elif isinstance(node, ast.ImportFrom) and node.module == RUNTIME_MODULE:
                outside.extend(
                    (path, alias.name)
                    for alias in node.names
                    if alias.name in GATED_IMPORTS or alias.name == "*"
                )
    assert outside == []
    assert approved_inside == {"execute_approved"}
