"""ADR-216 §12, §15 and G6: the three TPE-2 identity suites stay green with ASSISTANT_RAG_PASSIVE=1.

Each test replays the identity checks of ``test_tpe2_request_identity_p4``, ``_p5`` and
``_p51`` against the untouched 700-case P4 fixture, with the passive-retrieval flag on.
"""

import json

import pytest

from benchmarks.scripts import tpe2_request_digests as digests
from benchmarks.tests import test_tpe2_request_identity_p4 as p4
from benchmarks.tests import test_tpe2_request_identity_p5 as p5
from benchmarks.tests import test_tpe2_request_identity_p51 as p51
from src.application.services import passive_retrieval


@pytest.fixture(autouse=True)
def passive_on(monkeypatch):
    monkeypatch.setenv("ASSISTANT_RAG_PASSIVE", "1")
    assert passive_retrieval.passive_enabled()


@pytest.fixture(scope="module")
def recorded():
    return json.loads(digests.FIXTURE.read_text(encoding="utf-8"))


def test_p4_decision_requests_are_identical_with_the_flag_on(recorded):
    p4.test_default_registry_is_identical(recorded)
    p4.test_every_decision_request_is_identical_with_p4_capabilities_on(recorded)


def test_p5_decision_requests_are_identical_with_the_flag_on(recorded, monkeypatch):
    for name in p5.FLAGS:
        monkeypatch.setenv(name, "1")
    p5.test_every_decision_request_is_identical_with_p5_present_and_inert(
        recorded["cases"]
    )


def test_p51_decision_requests_are_identical_with_the_flag_on(recorded, monkeypatch):
    for name in p51.FLAGS:
        monkeypatch.setenv(name, "1")
    monkeypatch.delenv("ASSISTANT_DECISION_LAYER", raising=False)
    p51.test_flag_off_is_identical(recorded["cases"])
    p51.test_flag_on_with_an_inert_decision_is_identical(recorded["cases"], monkeypatch)
