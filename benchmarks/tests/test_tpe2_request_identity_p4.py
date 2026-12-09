"""TPE-2 decision requests stay byte-identical with every P4 capability on (ADR-209 §12.1).

The fixture was generated from untouched origin/production 1a57960. Here every case is replayed
with a ready code runner (``code_requested`` from ``code_intent``), the creation tools the
runner reports ready (pdf/pptx included once they exist), no RAG scope and no workspace. Any
digest change blocks merging.
"""

import asyncio
import json
from types import SimpleNamespace

import pytest

from benchmarks.scripts import tpe2_production_o2 as runner
from benchmarks.scripts import tpe2_request_digests as digests
from src.application.services.code_intent import code_intent
from src.infrastructure.code_sandbox import CodePolicy

READY_RUNNER = SimpleNamespace(ready=True, reason="ready", policy=CodePolicy())


def capable_registry(case, history, *, force_code=False):
    """The runner's registry for one case, rebuilt with the P4 capabilities switched on."""
    registry = runner.case_registry(case, history=history)
    creation = getattr(registry, "creation", None)
    registry.code_runner = READY_RUNNER
    registry.code_requested = force_code or code_intent(
        runner.prompt_for(case),
        creating=bool(getattr(creation, "requested", None)),
    )
    registry.rag_scope = ()
    registry.workspace_tools = None
    registry._specs = registry._build()
    return registry


@pytest.fixture(scope="module")
def recorded():
    return json.loads(digests.FIXTURE.read_text(encoding="utf-8"))


def test_fixture_covers_every_runner_case(recorded):
    cases = recorded["cases"]
    assert recorded["schema"] == 1
    assert recorded["source"].startswith("origin/production")
    assert len(cases) == 700
    assert set(cases) == {case.case_id for case in digests.all_cases()}
    assert sum(len(item["steps"]) for item in cases.values()) > 700


def test_every_decision_request_is_identical_with_p4_capabilities_on(recorded):
    computed = asyncio.run(digests.compute(capable_registry))
    changed = sorted(
        case_id
        for case_id, item in recorded["cases"].items()
        if computed.get(case_id) != item
    )
    assert changed == []


def test_default_registry_is_identical(recorded):
    computed = asyncio.run(digests.compute())
    assert computed == recorded["cases"]


def test_the_identity_check_detects_an_offered_code_run(recorded):
    # Guard against a vacuous check: offering code.run must change the request bytes.
    case = next(item for item in digests.all_cases() if item.case_id == "en-a-001")
    forced = asyncio.run(
        digests.case_digests(
            case, lambda case, history: capable_registry(case, history, force_code=True)
        )
    )
    assert forced["steps"][0] != recorded["cases"]["en-a-001"]["steps"][0]
